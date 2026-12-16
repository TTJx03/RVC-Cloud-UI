"""Streaming quality: SOLA crossfade, resampling, jitter buffer.

Covers the 2026-12-15 real-device report (choppy "electric mic"
audio, ~2 s playback buffer): block-boundary discontinuity, stale
audio accumulation, and non-low-latency defaults.
"""
import queue
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client.app import put_drop_oldest, trim_playback_buffer
from client.config import DEFAULT_PARAMS
from server.engine import PassthroughEngine
from server.rvc_engine_adapter import _resample, sola_crossfade, sola_params

SR = 48000


def _sine(start, count, freq=200.0, phase=0.0):
    t = (np.arange(start, start + count, dtype=np.float64)) / SR
    return np.sin(2 * np.pi * freq * t + phase).astype(np.float32)


class TestSolaParams(unittest.TestCase):
    def test_defaults(self):
        cf, search, cf_frames, search_frames = sola_params({}, SR, 4800)
        self.assertEqual((cf_frames, search_frames), (5, 2))
        self.assertEqual(cf, 2400)
        self.assertEqual(search, 960)

    def test_clamps(self):
        cf, search, cf_frames, search_frames = sola_params(
            {"crossfade": 5.0, "sola_search_window": 5000}, SR, 4800)
        self.assertEqual((cf_frames, search_frames), (10, 5))
        self.assertLessEqual(cf, 2400)       # capped at half block
        self.assertLessEqual(search, 2400)

    def test_zero_crossfade_disables(self):
        self.assertEqual(
            sola_params({"crossfade": 0}, SR, 4800), (0, 0, 0, 0))

    def test_garbage_config(self):
        cf, search, _, _ = sola_params(
            {"crossfade": "x", "sola_search_window": None}, SR, 4800)
        self.assertGreater(cf, 0)
        self.assertGreater(search, 0)


class TestSolaCrossfade(unittest.TestCase):
    """Future-buffer SOLA semantics.

    ``extended`` starts contiguous with the previous emitted block's
    end; the buffer returned is the segment *beyond* the emitted
    block (same timeline as the next extended head), never the
    emitted block's own tail — crossfading against the emitted tail
    repeats crossfade-length timeline every block (stutter).
    """
    B, CF, SEARCH = 4800, 1200, 480

    def _extended(self, start=None, phase=0.0):
        # Extended segment for the block starting at ``start``
        # (default: second block, contiguous after _sine(0, B)).
        if start is None:
            start = self.B
        return _sine(start, self.B + self.CF + self.SEARCH, phase=phase)

    def test_exact_length_and_future_buffer(self):
        # 210 Hz: period does not divide B/CF, so future buffer and
        # emitted tail are distinguishable.
        prev_buffer = _sine(self.B, self.CF, freq=210.0)
        extended = _sine(self.B, self.B + self.CF + self.SEARCH,
                         freq=210.0)
        out, buffer = sola_crossfade(
            prev_buffer, extended, self.B, self.CF, self.SEARCH)
        self.assertEqual(out.size, self.B)
        self.assertEqual(buffer.size, self.CF)
        # Identical timeline: blend is a no-op, buffer is the future
        # segment after the emitted block, not its tail.
        np.testing.assert_allclose(
            out, _sine(self.B, self.B, freq=210.0), atol=1e-6)
        np.testing.assert_allclose(
            buffer, _sine(2 * self.B, self.CF, freq=210.0), atol=1e-6)
        self.assertFalse(np.allclose(buffer, out[-self.CF:]))

    def test_boundary_continuity_vs_raw_concat(self):
        prev = _sine(0, self.B)
        prev_buffer = _sine(self.B, self.CF)
        extended = self._extended(phase=0.9)  # phase discontinuity
        out, _ = sola_crossfade(
            prev_buffer, extended, self.B, self.CF, self.SEARCH)
        sola_jump = abs(float(out[0]) - float(prev[-1]))
        raw_jump = abs(float(extended[0]) - float(prev[-1]))
        self.assertLess(sola_jump, raw_jump)
        self.assertLess(sola_jump, 0.05)  # ~one sample of sine slope

    def test_stream_no_repetition_and_small_jumps(self):
        # Contiguous sine stream, phase discontinuity injected per
        # block (as independent pipeline calls produce).  Emitted
        # concatenation must keep exact duration and dominant
        # frequency: repeating CF of timeline per block (the old
        # flaw) would stretch the period and drop zero crossings
        # from 400 to ~320.
        phases = [0.0, 0.9, -0.7, 1.3, 0.4, -1.1, 0.2, 0.8, -0.3, 1.0]
        buffer, blocks = None, []
        for i, phase in enumerate(phases):
            extended = self._extended(start=i * self.B, phase=phase)
            out, buffer = sola_crossfade(
                buffer, extended, self.B, self.CF, self.SEARCH)
            self.assertEqual(out.size, self.B)
            self.assertEqual(buffer.size, self.CF)
            blocks.append(out)
        emitted = np.concatenate(blocks)
        self.assertEqual(emitted.size, len(phases) * self.B)
        jumps = [abs(float(blocks[i][0]) - float(blocks[i - 1][-1]))
                 for i in range(1, len(blocks))]
        self.assertLess(max(jumps), 0.05)
        zero_crossings = int(np.sum(emitted[:-1] * emitted[1:] < 0))
        expected = 2 * 200 * emitted.size / SR  # 200 Hz sine
        self.assertAlmostEqual(zero_crossings, expected, delta=4)

    def test_first_block_nominal_offset_no_blend(self):
        extended = self._extended(start=0)
        out, buffer = sola_crossfade(
            None, extended, self.B, self.CF, self.SEARCH)
        offset = self.SEARCH // 2
        np.testing.assert_allclose(
            out, extended[offset:offset + self.B], atol=1e-6)
        np.testing.assert_allclose(
            buffer, extended[offset + self.B:offset + self.B + self.CF],
            atol=1e-6)

    def test_short_extended_degrades(self):
        prev_buffer = _sine(self.B, self.CF)
        short = self._extended()[:self.B + self.CF]  # no search room
        out, buffer = sola_crossfade(
            prev_buffer, short, self.B, self.CF, self.SEARCH)
        self.assertEqual(out.size, self.B)
        np.testing.assert_allclose(buffer, _sine(2 * self.B, self.CF),
                                   atol=1e-6)
        # Shorter than a block: zero-padded block and buffer.
        tiny = self._extended()[:100]
        out, buffer = sola_crossfade(None, tiny, self.B, self.CF,
                                     self.SEARCH)
        self.assertEqual(out.size, self.B)
        np.testing.assert_allclose(out[:100], tiny, atol=1e-6)
        self.assertTrue(np.all(out[100:] == 0))
        self.assertEqual(buffer.size, self.CF)
        self.assertTrue(np.all(buffer == 0))

    def test_zero_crossfade_plain_block(self):
        extended = self._extended(start=0)
        out, buffer = sola_crossfade(None, extended, self.B, 0, 0)
        np.testing.assert_allclose(out, extended[:self.B], atol=1e-6)
        self.assertEqual(buffer.size, 0)


class TestResample(unittest.TestCase):
    def test_length_and_identity(self):
        x = _sine(0, 4800)
        self.assertEqual(_resample(x, SR, 16000).size, 1600)
        self.assertEqual(_resample(x, SR, SR).size, 4800)
        self.assertEqual(_resample(np.zeros(0, dtype=np.float32),
                                   SR, 16000).size, 0)

    def test_pitch_shift_keeps_length(self):
        x = _sine(0, 4800)
        shifted = PassthroughEngine._pitch_shift(x, 12.0)
        self.assertEqual(shifted.size, 4800)
        self.assertTrue(np.all(np.isfinite(shifted)))


class TestPlaybackBuffer(unittest.TestCase):
    def test_within_budget_untouched(self):
        buf = bytearray(b"\x01\x00" * (SR // 2))  # 500 ms
        self.assertEqual(trim_playback_buffer(buf, SR), 0)
        self.assertEqual(len(buf), SR)

    def test_over_budget_trimmed_to_target(self):
        buf = bytearray(b"\x01\x00" * (SR * 2))  # 2 s, the incident
        dropped = trim_playback_buffer(buf, SR)
        self.assertGreater(dropped, 0)
        self.assertEqual(len(buf), int(SR * 0.3) * 2)  # 300 ms target

    def test_drop_is_sample_aligned(self):
        buf = bytearray(b"\x01\x00" * SR + b"\x01")  # odd byte count
        trim_playback_buffer(buf, SR)
        self.assertEqual(len(buf) % 2, 0)


class TestSendQueue(unittest.TestCase):
    def test_drop_oldest_never_accumulates(self):
        q: "queue.Queue[bytes]" = queue.Queue(maxsize=8)
        dropped = sum(put_drop_oldest(q, bytes([i])) for i in range(20))
        self.assertEqual(dropped, 12)
        self.assertEqual(q.qsize(), 8)
        self.assertEqual(q.get_nowait(), bytes([12]))  # oldest kept
        self.assertEqual(q.get_nowait(), bytes([13]))


class TestDefaults(unittest.TestCase):
    def test_low_latency_defaults(self):
        self.assertEqual(DEFAULT_PARAMS["sample_length"], 0.1)
        self.assertEqual(DEFAULT_PARAMS["extra_inference_time"], 0.25)


if __name__ == "__main__":
    unittest.main()


from client.app import decay_tail_pcm, fade_in_pcm, hostapi_rank, sort_devices
from client.config import DEFAULT_PARAMS as _DP
from server.rvc_engine_adapter import DeEsser, NoiseGate, input_rms_db


class TestNoiseGate(unittest.TestCase):
    """Silence must not come out as synthesised hiss (2026-12-15)."""

    def test_silence_stays_closed(self):
        gate = NoiseGate()
        out = gate.apply(np.ones(4800, dtype=np.float32),
                         -120.0, -40.0, SR)
        self.assertTrue(np.all(out == 0.0))
        self.assertEqual(gate.gain, 0.0)

    def test_loud_block_opens_with_fast_attack(self):
        gate = NoiseGate()
        env = gate.envelope(-20.0, -40.0, 4800, SR)
        self.assertEqual(env[-1], 1.0)
        # fully open within ~10 ms, monotonic ramp, no click step
        self.assertGreaterEqual(env[int(SR * 0.010)], 0.99)
        self.assertTrue(np.all(np.diff(env) >= 0))
        self.assertLess(float(np.max(np.diff(env))), 0.01)

    def test_hangover_then_release_to_zero(self):
        gate = NoiseGate()
        gate.envelope(-20.0, -40.0, 4800, SR)      # open
        # 100 ms blocks of silence: hangover 250 ms keeps gate open
        env = gate.envelope(-120.0, -40.0, 4800, SR)
        self.assertEqual(env[-1], 1.0)
        env = gate.envelope(-120.0, -40.0, 4800, SR)
        self.assertEqual(env[-1], 1.0)
        # hangover exhausted: release fades to zero, monotonic
        for _ in range(3):
            env = gate.envelope(-120.0, -40.0, 4800, SR)
        self.assertEqual(env[-1], 0.0)
        self.assertTrue(np.all(np.diff(env) <= 0))

    def test_quiet_speech_below_threshold_gated(self):
        gate = NoiseGate()
        gate.envelope(-20.0, -40.0, 4800, SR)
        for _ in range(6):
            env = gate.envelope(-55.0, -40.0, 4800, SR)
        self.assertEqual(env[-1], 0.0)

    def test_input_rms_db(self):
        silence = np.zeros(4800, dtype="<i2").tobytes()
        self.assertEqual(input_rms_db(silence), -120.0)
        loud = (np.ones(4800) * 16384).astype("<i2").tobytes()
        self.assertAlmostEqual(input_rms_db(loud), -6.02, places=1)

    def test_default_threshold_is_minus_40(self):
        self.assertEqual(_DP["response_threshold"], -40.0)


class TestDeEsser(unittest.TestCase):
    """Sibilant HF bursts tamed, normal speech untouched (2026-12-16)."""

    SR24 = 24000

    def _hf_energy(self, x):
        spectrum = np.fft.rfft(x * np.hanning(len(x)))
        freqs = np.fft.rfftfreq(len(x), 1 / self.SR24)
        return float(np.sum(np.abs(spectrum[freqs > 6000]) ** 2))

    def test_sibilant_burst_hf_reduced(self):
        t = np.arange(self.SR24 // 2) / self.SR24
        x = 0.5 * np.sin(2 * np.pi * 200 * t)
        x[self.SR24 // 4:] += 0.5 * np.sin(
            2 * np.pi * 8000 * t[self.SR24 // 4:])
        out = DeEsser().process(x.astype(np.float32), self.SR24)
        seg = slice(self.SR24 // 4 + 2400, None)  # settled burst
        self.assertLess(self._hf_energy(out[seg]),
                        0.7 * self._hf_energy(x[seg]))

    def test_pure_low_tone_unchanged(self):
        t = np.arange(self.SR24 // 2) / self.SR24
        x = (0.5 * np.sin(2 * np.pi * 200 * t)).astype(np.float32)
        out = DeEsser().process(x, self.SR24)
        rms = lambda a: float(np.sqrt(np.mean(np.square(a))))
        self.assertAlmostEqual(rms(out) / rms(x), 1.0, delta=0.01)

    def test_silence_stays_silence_and_blocks_carry_state(self):
        deesser = DeEsser()
        out = deesser.process(np.zeros(6240, dtype=np.float32), self.SR24)
        self.assertTrue(np.all(out == 0.0))
        t = np.arange(6240 * 3) / self.SR24
        x = (0.5 * np.sin(2 * np.pi * 8000 * t)).astype(np.float32)
        blocks = [deesser.process(x[i:i + 6240], self.SR24)
                  for i in range(0, len(x), 6240)]
        self.assertEqual([len(b) for b in blocks], [6240] * 3)
        self.assertLess(deesser.last_gain, 0.6)  # burst engaged
        deesser.reset()
        self.assertEqual(deesser.last_gain, 1.0)


class TestUnderrunConcealment(unittest.TestCase):
    def test_decay_tail_to_zero(self):
        pcm = decay_tail_pcm(20000, 1024, SR)
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
        self.assertEqual(samples.size, 1024)
        self.assertLess(abs(samples[0]), 20000)     # no hard step up
        self.assertLess(abs(samples[-1]), 20000 * 0.02)  # ~98% decayed
        self.assertTrue(np.all(np.diff(np.abs(samples)) <= 0))

    def test_decay_tail_zero_and_empty(self):
        self.assertTrue(np.all(
            np.frombuffer(decay_tail_pcm(0, 100, SR), dtype="<i2") == 0))
        self.assertEqual(decay_tail_pcm(1000, 0, SR), b"")

    def test_fade_in_ramps_from_zero(self):
        pcm = (np.ones(4800) * 10000).astype("<i2").tobytes()
        out = np.frombuffer(fade_in_pcm(pcm, SR), dtype="<i2")
        self.assertEqual(out[0], 0)
        fade_len = int(SR * 0.005)
        self.assertTrue(np.all(np.diff(out[:fade_len].astype(int)) >= 0))
        self.assertEqual(out[fade_len + 10], 10000)  # untouched after


class TestDeviceOrdering(unittest.TestCase):
    def test_wasapi_before_mme_same_device(self):
        devices = [
            {"index": 4, "name": "Mix 03", "hostapi": "MME"},
            {"index": 26, "name": "Mix 03", "hostapi": "Windows DirectSound"},
            {"index": 40, "name": "Mix 03", "hostapi": "Windows WASAPI"},
            {"index": 41, "name": "Other", "hostapi": "Windows WASAPI"},
        ]
        ordered = sort_devices(devices)
        self.assertEqual([d["index"] for d in ordered], [40, 41, 26, 4])
        # indices preserved for opening the real device
        self.assertEqual(ordered[0]["name"], "Mix 03")

    def test_rank_order(self):
        self.assertLess(hostapi_rank("Windows WASAPI"),
                        hostapi_rank("Windows DirectSound"))
        self.assertLess(hostapi_rank("Windows DirectSound"),
                        hostapi_rank("MME"))


class TestPlaybackGate(unittest.TestCase):
    def _bytes(self, ms):
        return int(SR * ms / 1000) * 2

    def test_primes_until_250ms(self):
        from client.app import PlaybackGate
        gate = PlaybackGate()
        self.assertFalse(gate.decide(0, SR, 0.0))
        self.assertFalse(gate.decide(self._bytes(200), SR, 0.2))
        self.assertTrue(gate.decide(self._bytes(250), SR, 0.3))
        self.assertTrue(gate.primed)
        # Once primed, partial buffer still plays.
        self.assertTrue(gate.decide(self._bytes(20), SR, 0.4))

    def test_prime_timeout_with_trickle(self):
        from client.app import PlaybackGate
        gate = PlaybackGate()
        self.assertFalse(gate.decide(self._bytes(50), SR, 0.0))
        self.assertFalse(gate.decide(self._bytes(50), SR, 1.9))
        self.assertTrue(gate.decide(self._bytes(50), SR, 2.1))
        # No audio at all never primes, even past the timeout.
        gate2 = PlaybackGate()
        self.assertFalse(gate2.decide(0, SR, 0.0))
        self.assertFalse(gate2.decide(0, SR, 10.0))

    def test_reprimes_after_severe_empty(self):
        from client.app import PlaybackGate
        gate = PlaybackGate()
        self.assertTrue(gate.decide(self._bytes(300), SR, 0.0))
        self.assertFalse(gate.decide(0, SR, 1.0))   # empty starts
        self.assertTrue(gate.primed)                # not yet severe
        # 300-900 ms empty no longer re-primes (that refill wait
        # was itself heard as a dropout after long running).
        self.assertFalse(gate.decide(0, SR, 1.9))
        self.assertTrue(gate.primed)
        self.assertFalse(gate.decide(0, SR, 2.01))  # >1 s empty
        self.assertFalse(gate.primed)
        # Re-prime target is only 150 ms, not the initial 250 ms.
        self.assertFalse(gate.decide(self._bytes(100), SR, 2.1))
        self.assertTrue(gate.decide(self._bytes(150), SR, 2.2))

    def test_brief_empty_does_not_reprime(self):
        from client.app import PlaybackGate
        gate = PlaybackGate()
        self.assertTrue(gate.decide(self._bytes(300), SR, 0.0))
        self.assertFalse(gate.decide(0, SR, 1.0))
        self.assertTrue(gate.decide(self._bytes(100), SR, 1.1))
        self.assertTrue(gate.primed)


class TestAdaptiveJitterBuffer(unittest.TestCase):
    def test_steps_up_on_frequent_underruns_and_caps(self):
        from client.app import AdaptiveJitterBuffer
        jitter = AdaptiveJitterBuffer()
        self.assertEqual((jitter.target_ms, jitter.max_ms), (300, 600))
        for i in range(5):
            jitter.note_underrun(i * 1.0)
        self.assertEqual(jitter.target_ms, 300)     # >5 required
        jitter.note_underrun(5.0)
        self.assertEqual((jitter.target_ms, jitter.max_ms), (400, 700))
        for i in range(6):
            jitter.note_underrun(6.0 + i)
        self.assertEqual(jitter.target_ms, 500)
        for i in range(6):
            jitter.note_underrun(20.0 + i)
        self.assertEqual(jitter.target_ms, 500)     # capped

    def test_sparse_underruns_do_not_step_up(self):
        from client.app import AdaptiveJitterBuffer
        jitter = AdaptiveJitterBuffer()
        for i in range(10):
            jitter.note_underrun(i * 5.0)           # never >5 in 10 s
        self.assertEqual(jitter.target_ms, 300)

    def test_steps_down_after_clean_minute(self):
        from client.app import AdaptiveJitterBuffer
        jitter = AdaptiveJitterBuffer()
        for i in range(12):
            jitter.note_underrun(float(i))
        self.assertEqual(jitter.target_ms, 500)
        jitter.poll(11.0 + 59.0)
        self.assertEqual(jitter.target_ms, 500)
        jitter.poll(11.0 + 61.0)
        self.assertEqual(jitter.target_ms, 400)
        jitter.poll(11.0 + 61.0 + 61.0)
        self.assertEqual(jitter.target_ms, 300)
        jitter.poll(1000.0)
        self.assertEqual(jitter.target_ms, 300)     # floor

    def test_block_aware_ceiling_absorbs_bursts(self):
        from client.app import AdaptiveJitterBuffer
        jitter = AdaptiveJitterBuffer()
        jitter.set_block_ms(260)                    # 本地同款 blocks
        self.assertEqual(jitter.target_ms, 300)
        # Ceiling >= target + block, with burst headroom: a normal
        # 667 ms post-burst buffer must not be trimmed/counted.
        self.assertGreaterEqual(jitter.max_ms, 300 + 260)
        buf = bytearray(int(SR * 0.667) * 2)
        self.assertEqual(trim_playback_buffer(
            buf, SR, target_ms=jitter.target_ms,
            max_ms=jitter.max_ms), 0)
        # Truly stale audio still trims to target.
        buf2 = bytearray(SR * 2)                    # 1000 ms
        self.assertGreater(trim_playback_buffer(
            buf2, SR, target_ms=jitter.target_ms,
            max_ms=jitter.max_ms), 0)
        self.assertEqual(len(buf2), int(SR * 0.3) * 2)
        # Target never below one block (0.5 s 抗抖动 blocks).
        jitter.set_block_ms(500)
        self.assertEqual(jitter.target_ms, 500)
        self.assertGreaterEqual(jitter.max_ms, 500 + 500)

    def test_trim_with_raised_target(self):
        buf = bytearray(SR * 2)                     # 1000 ms
        dropped = trim_playback_buffer(buf, SR, target_ms=500, max_ms=800)
        self.assertGreater(dropped, 0)
        self.assertEqual(len(buf), int(SR * 0.5) * 2)
        buf2 = bytearray(int(SR * 0.7) * 2)         # 700 ms < ceiling
        self.assertEqual(
            trim_playback_buffer(buf2, SR, target_ms=500, max_ms=800), 0)


class TestUnderrunWatchdog(unittest.TestCase):
    def _wd(self):
        from client.app import UnderrunWatchdog
        return UnderrunWatchdog()

    def _tick(self, wd, now, underruns=0, dropped=0, buffer_ms=300,
              out_age=0.1, streaming=True, mic_age=0.1, rtt_ms=None):
        return wd.tick(now, underruns, dropped, buffer_ms, out_age,
                       streaming, last_mic_send_age_s=mic_age,
                       rtt_ms=rtt_ms)

    def test_healthy_and_idle_never_trigger(self):
        wd = self._wd()
        for i in range(20):
            self.assertIsNone(self._tick(wd, i * 0.5, underruns=i))
        # Idle: even terrible counters/empty buffer do not trigger.
        self.assertIsNone(self._tick(wd, 100.0, underruns=999,
                                     buffer_ms=0, out_age=99,
                                     streaming=False))
        self.assertEqual(wd.recovery_count, 0)

    def test_burst_full_buffer_adapts_then_cooldown(self):
        # Burst with audio still buffered: adapt only, never clear.
        wd = self._wd()
        self.assertIsNone(self._tick(wd, 0.0, underruns=0))
        self.assertIsNone(self._tick(wd, 2.0, underruns=29))
        self.assertEqual(self._tick(wd, 4.0, underruns=30), "adapt")
        self.assertEqual(wd.adapt_count, 1)
        self.assertEqual(wd.recovery_count, 0)
        # Counters reset; another burst inside the 10 s cooldown
        # must not re-trigger.
        self.assertIsNone(self._tick(wd, 5.0, underruns=0))
        self.assertIsNone(self._tick(wd, 8.0, underruns=40))
        self.assertEqual(wd.adapt_count, 1)

    def test_burst_empty_buffer_soft_resyncs(self):
        wd = self._wd()
        self._tick(wd, 0.0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 1.0, underruns=30, buffer_ms=0), "soft")
        self.assertEqual(wd.recovery_count, 1)
        self.assertEqual(wd.adapt_count, 0)

    def test_burst_counts_drops_too_and_window_expires(self):
        wd = self._wd()
        self.assertIsNone(self._tick(wd, 0.0, underruns=0, dropped=0))
        # Spread over >5 s: never 30 inside the window.
        self.assertIsNone(self._tick(wd, 6.0, underruns=20, dropped=9))
        self.assertIsNone(self._tick(wd, 12.0, underruns=40, dropped=18))
        # Drops + underruns combined inside 5 s do trigger
        # (buffered audio -> adapt, not a buffer-clearing resync).
        wd2 = self._wd()
        self._tick(wd2, 0.0)
        self.assertEqual(
            self._tick(wd2, 3.0, underruns=15, dropped=15), "adapt")

    def test_empty_buffer_triggers_after_1p5s(self):
        wd = self._wd()
        self.assertIsNone(self._tick(wd, 0.0, buffer_ms=0))
        self.assertIsNone(self._tick(wd, 1.4, buffer_ms=0))
        self.assertEqual(self._tick(wd, 1.5, buffer_ms=0), "soft")
        # Refill before 1.5 s clears the empty timer.
        wd2 = self._wd()
        self._tick(wd2, 0.0, buffer_ms=0)
        self._tick(wd2, 1.0, buffer_ms=200)
        self.assertIsNone(self._tick(wd2, 2.0, buffer_ms=0))
        self.assertIsNone(self._tick(wd2, 3.4, buffer_ms=0))
        # No audio ever flowed (priming): empty is not abnormal.
        wd3 = self._wd()
        self.assertIsNone(self._tick(wd3, 0.0, buffer_ms=0,
                                     out_age=None))
        self.assertIsNone(self._tick(wd3, 5.0, buffer_ms=0,
                                     out_age=None))

    def test_stall_triggers_only_while_mic_sending(self):
        wd = self._wd()
        self.assertIsNone(self._tick(wd, 0.0, out_age=2.9))
        self.assertEqual(self._tick(wd, 0.5, out_age=3.0), "soft")
        # Mic not sending (user stopped speaking / muted upstream):
        # no AUDIO_OUT is expected, not a stall.
        wd2 = self._wd()
        self.assertIsNone(self._tick(wd2, 0.0, out_age=10.0,
                                     mic_age=10.0))
        self.assertIsNone(self._tick(wd2, 1.0, out_age=10.0,
                                     mic_age=None))

    def test_escalation_soft_then_hard_then_clean_reset(self):
        # Escalation is driven by empty-buffer (soft) triggers;
        # adapt bursts in between do not count toward hard.
        wd = self._wd()
        self._tick(wd, 0.0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 1.0, underruns=30, buffer_ms=0), "soft")
        # Adapt burst after cooldown: still just adapt, and it
        # does not refresh the escalation window.
        self._tick(wd, 12.0, underruns=0)
        self.assertEqual(self._tick(wd, 13.0, underruns=30), "adapt")
        # Empty again within 60 s of the soft recovery: hard.
        self._tick(wd, 24.0, underruns=0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 25.0, underruns=30, buffer_ms=0), "hard")
        # Still within 60 s of last soft/hard: stays hard.
        self._tick(wd, 36.0, underruns=0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 37.0, underruns=30, buffer_ms=0), "hard")
        # 120 s without soft/hard resets escalation to soft.
        self._tick(wd, 100.0, underruns=0)
        self._tick(wd, 158.0, underruns=0)
        self.assertEqual(
            self._tick(wd, 159.0, underruns=30, buffer_ms=0), "soft")
        self.assertEqual(wd.recovery_count, 4)
        self.assertEqual(wd.adapt_count, 1)

    def test_adapt_never_escalates_on_its_own(self):
        wd = self._wd()
        for i, t in enumerate((0.0, 12.0, 24.0)):
            self._tick(wd, t, underruns=0)
            self.assertEqual(
                self._tick(wd, t + 1.0, underruns=30), "adapt")
        self.assertEqual(wd.recovery_count, 0)
        self.assertEqual(wd.adapt_count, 3)

    def test_rtt_spike_adapts_without_clearing(self):
        # 2026-12-16 gaming: tunnel RTT 37 -> 650/1057 ms drained
        # the buffer.  Spike with audio buffered: adapt early.
        wd = self._wd()
        self.assertIsNone(self._tick(wd, 0.0, rtt_ms=37))
        self.assertIsNone(self._tick(wd, 1.0, rtt_ms=300))
        self.assertEqual(self._tick(wd, 2.0, rtt_ms=650), "adapt")
        self.assertEqual(wd.last_trigger_reason, "rtt")
        self.assertEqual(wd.adapt_count, 1)
        self.assertEqual(wd.recovery_count, 0)
        # Same spike inside the 10 s cooldown: no re-trigger.
        self.assertIsNone(self._tick(wd, 5.0, rtt_ms=1057))
        # After cooldown a fresh spike adapts again, never hard.
        self.assertEqual(self._tick(wd, 13.0, rtt_ms=800), "adapt")
        self.assertEqual(wd.recovery_count, 0)

    def test_rtt_spike_empty_buffer_waits_for_empty_timer(self):
        # RTT alone must not soft-resync; empty/stall timers govern.
        wd = self._wd()
        self.assertIsNone(
            self._tick(wd, 0.0, buffer_ms=0, rtt_ms=900))
        self.assertIsNone(
            self._tick(wd, 1.0, buffer_ms=0, rtt_ms=900))
        self.assertEqual(
            self._tick(wd, 1.5, buffer_ms=0, rtt_ms=900), "soft")
        self.assertEqual(wd.last_trigger_reason, "empty")
        # Idle: RTT spike never triggers.
        wd2 = self._wd()
        self.assertIsNone(self._tick(wd2, 0.0, rtt_ms=2000,
                                     streaming=False))

    def test_device_hint_recommends_wasapi_non_exclusive(self):
        src = (Path(__file__).resolve().parent.parent
               / "src" / "client" / "app.py").read_text(
                   encoding="utf-8")
        self.assertNotIn("避免 MME", src)
        self.assertIn("不开独占", src)
        self.assertIn("MME 版可作备选", src)

    def test_reset_clears_cooldown_and_escalation(self):
        wd = self._wd()
        self._tick(wd, 0.0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 1.0, underruns=30, buffer_ms=0), "soft")
        wd.reset()
        self.assertEqual(wd.recovery_count, 0)
        self.assertEqual(wd.adapt_count, 0)
        self._tick(wd, 2.0, buffer_ms=0)
        self.assertEqual(
            self._tick(wd, 3.0, underruns=30, buffer_ms=0), "soft")


class TestRollingCounter(unittest.TestCase):
    def test_rolling_60s_window(self):
        from client.app import RollingCounter
        rc = RollingCounter(60.0)
        rc.add(0.0, 8)
        rc.add(30.0, 5)
        self.assertEqual(rc.count(30.0), 13)
        # After a clean minute the recent rate returns to 0 even
        # though cumulative totals would stay stuck at 8/5.
        self.assertEqual(rc.count(61.0), 5)
        self.assertEqual(rc.count(91.0), 0)
        rc.add(100.0)
        self.assertEqual(rc.count(100.0), 1)
        rc.reset()
        self.assertEqual(rc.count(100.0), 0)
        rc.add(100.0, 0)          # no-op
        self.assertEqual(rc.count(100.0), 0)


class TestJitterStepUp(unittest.TestCase):
    def test_step_up_raises_target_and_caps(self):
        from client.app import AdaptiveJitterBuffer
        jitter = AdaptiveJitterBuffer()
        self.assertEqual(jitter.target_ms, 300)
        self.assertEqual(jitter.step_up(0.0), 400)
        self.assertEqual(jitter.step_up(1.0), 500)
        self.assertEqual(jitter.step_up(2.0), 500)   # capped
        # Clean minute steps back down as before.
        jitter.poll(62.0)
        self.assertEqual(jitter.target_ms, 400)


class TestWireSampleRates(unittest.TestCase):
    """16 kHz up / 24 kHz down wire rates (tunnel-jitter hardening).

    RTT spiked to 650-2236 ms through the paramiko SSH tunnel while
    inference stayed ~21 ms; halving-plus the audio bytes each way
    (96+96 -> 32+48 KB/s) eases encryption/GIL contention.  Old
    clients (no output_sample_rate in CONFIG) must keep getting
    audio back at the input rate.
    """

    def test_config_requests_24k_downlink(self):
        from client.config import (
            WIRE_INPUT_SAMPLE_RATE, WIRE_OUTPUT_SAMPLE_RATE,
            build_server_config)
        self.assertEqual(WIRE_INPUT_SAMPLE_RATE, 16000)
        self.assertEqual(WIRE_OUTPUT_SAMPLE_RATE, 32000)
        config = build_server_config(dict(DEFAULT_PARAMS))
        self.assertEqual(config["output_sample_rate"], 32000)
        # Garbage override falls back to the wire default.
        config = build_server_config(
            dict(DEFAULT_PARAMS, output_sample_rate="x"))
        self.assertEqual(config["output_sample_rate"], 32000)

    def test_resolve_output_rate_compat(self):
        from server.engine import resolve_output_rate
        self.assertEqual(resolve_output_rate({}, 48000), 48000)
        self.assertEqual(resolve_output_rate({}, 16000), 16000)
        self.assertEqual(
            resolve_output_rate({"output_sample_rate": 24000}, 16000),
            24000)
        self.assertEqual(
            resolve_output_rate({"output_sample_rate": "x"}, 16000),
            16000)
        self.assertEqual(
            resolve_output_rate({"output_sample_rate": 999999}, 16000),
            16000)

    def test_passthrough_16k_in_24k_out(self):
        engine = PassthroughEngine()
        pcm = (0.5 * np.sin(2 * np.pi * 220
                            * np.arange(4160) / 16000.0)
               * 32767).astype("<i2").tobytes()  # 0.26 s at 16 kHz
        out, stats = engine.process_audio(
            pcm, {"response_threshold": -60.0,
                  "output_sample_rate": 24000}, 16000)
        self.assertEqual(len(out) // 2, 6240)  # 0.26 s at 24 kHz
        self.assertEqual(stats["sample_rate"], 24000)
        # Old client: no key -> back at input rate, same length.
        out, stats = engine.process_audio(
            pcm, {"response_threshold": -60.0}, 16000)
        self.assertEqual(len(out) // 2, 4160)
        self.assertEqual(stats["sample_rate"], 16000)

    def test_adapter_framing_16k_in_24k_out(self):
        import sys as _sys
        import types
        from server.rvc_engine_adapter import RVCPackageEngine

        class _FakeTensor:
            def __init__(self, arr):
                self.arr = arr

            def to(self, _device):
                return self

        fake_torch = types.ModuleType("torch")
        fake_torch.from_numpy = lambda arr: _FakeTensor(arr)
        saved = _sys.modules.get("torch")
        _sys.modules["torch"] = fake_torch
        try:
            engine = RVCPackageEngine.__new__(RVCPackageEngine)
            engine._buffer_16k = np.zeros(0, dtype=np.float32)
            engine._sola_buffer = None
            engine._sola_key = None
            engine.index_path = None

            class _Pipeline:
                tgt_sr = 40000
                device = "cpu"
                f0_up_key = 0
                formant_shift = 0.0
                index_rate = 0.0

                def infer(self, _wav, _block, _skip, return_length,
                          _method):
                    # return_length is in 10 ms frames at tgt_sr.
                    n = return_length * 400
                    t = np.arange(n) / 40000.0
                    return (0.5 * np.sin(2 * np.pi * 220 * t)
                            ).astype(np.float32)

            engine._pipeline = _Pipeline()
            pcm = (0.5 * np.sin(2 * np.pi * 220
                                * np.arange(4160) / 16000.0)
                   * 32767).astype("<i2").tobytes()
            config = {"crossfade": 0.05, "sola_search_window": 20,
                      "extra_inference_time": 1.4, "loudness_factor": 1.0}
            for _ in range(3):  # SOLA state across blocks
                out = engine._infer_chunk(pcm, config, 16000, 24000)
                self.assertEqual(out.size, 6240)  # 0.26 s at 24 kHz
        finally:
            if saved is None:
                _sys.modules.pop("torch", None)
            else:
                _sys.modules["torch"] = saved

    def test_client_audio_out_rate_and_resample(self):
        from client.app import audio_out_rate, resample_int16
        self.assertEqual(audio_out_rate({"sample_rate": 24000}), 24000)
        self.assertEqual(audio_out_rate({"sample_rate": 48000}), 48000)
        self.assertEqual(audio_out_rate({}), 48000)
        self.assertEqual(audio_out_rate({"sample_rate": "x"}), 48000)
        # 0.26 s at 24 kHz -> 0.26 s at 48 kHz device rate.
        pcm24 = np.zeros(6240, dtype="<i2").tobytes()
        self.assertEqual(len(resample_int16(pcm24, 24000, 48000)) // 2,
                         12480)
        # Mic 0.26 s at 48 kHz -> 16 kHz wire block.
        pcm48 = np.zeros(12480, dtype="<i2").tobytes()
        self.assertEqual(len(resample_int16(pcm48, 48000, 16000)) // 2,
                         4160)
