"""Post-stage FX rack (stage 4): de-esser, vocal EQ, light
compressor, small-room reverb, soft limiter.

Pure CPU, zero added latency (sample-by-sample / IIR only, no
lookahead).  Algorithm ideas reference RVC Studio's fx_rack
(MIT); implemented independently.  All effects default off;
when every effect is bypassed the input is returned unchanged.
"""
import math

import numpy as np

DEFAULT_FX = {
    "deesser": {"enabled": False, "amount": 30.0},
    "eq": {"enabled": False, "low_cut_hz": 80.0,
           "presence_db": 0.0, "high_shelf_db": 0.0},
    "compressor": {"enabled": False, "threshold_db": -18.0,
                   "ratio": 2.5, "attack_ms": 10.0,
                   "release_ms": 120.0, "makeup_db": 2.0},
    "reverb": {"enabled": False, "wet_pct": 6.0, "decay_s": 0.22,
               "predelay_ms": 4.0, "high_cut_hz": 6000.0},
    "limiter": {"enabled": False, "ceiling_db": -0.5},
}
ORDER = ("deesser", "eq", "compressor", "reverb", "limiter")


def _biquad(kind, fc, gain_db, q, sr):
    fc = min(max(fc, 20.0), sr * 0.45)
    w = 2 * math.pi * fc / sr
    alpha = math.sin(w) / (2 * q)
    cw = math.cos(w)
    if kind == "highpass":
        b = [(1 + cw) / 2, -(1 + cw), (1 + cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    elif kind == "peaking":
        A = 10 ** (gain_db / 40)
        b = [1 + alpha * A, -2 * cw, 1 - alpha * A]
        a = [1 + alpha / A, -2 * cw, 1 - alpha / A]
    elif kind == "highshelf":
        A = 10 ** (gain_db / 40)
        s = 2 * math.sqrt(A) * alpha
        b = [A * ((A + 1) + (A - 1) * cw + s),
             -2 * A * ((A - 1) + (A + 1) * cw),
             A * ((A + 1) + (A - 1) * cw - s)]
        a = [(A + 1) - (A - 1) * cw + s,
             2 * ((A - 1) - (A + 1) * cw),
             (A + 1) - (A - 1) * cw - s]
    else:  # lowpass
        b = [(1 - cw) / 2, 1 - cw, (1 - cw) / 2]
        a = [1 + alpha, -2 * cw, 1 - alpha]
    return (np.array(b) / a[0], np.array(a) / a[0])


class _BiquadState:
    def __init__(self):
        self.coeff_key = None
        self.b = self.a = None
        self.zi = None

    def process(self, x, kind, fc, gain_db, q, sr):
        from scipy.signal import lfilter
        key = (kind, round(fc, 1), round(gain_db, 2), q, sr)
        if key != self.coeff_key:
            self.coeff_key = key
            self.b, self.a = _biquad(kind, fc, gain_db, q, sr)
            self.zi = np.zeros(2)
        y, self.zi = lfilter(self.b, self.a, x, zi=self.zi)
        return y


class FxRack:
    """Stateful post chain; one instance per engine."""

    def __init__(self):
        self._deess_bp = _BiquadState()
        self._deess_env = 0.0
        self._eq_hp = _BiquadState()
        self._eq_peak = _BiquadState()
        self._eq_shelf = _BiquadState()
        self._comp_env = 0.0
        self._verb_combs = None
        self._verb_allpass = None
        self._verb_lp = _BiquadState()
        self._verb_predelay = np.zeros(0, dtype=np.float64)

    def reset(self):
        self.__init__()

    @staticmethod
    def _envelope(level, attack_ms, release_ms, sr, state):
        """One-pole envelope via lfilter (release coef) with attack
        approximated by a short max-window; state carries tail."""
        from scipy.signal import lfilter
        rel = math.exp(-1.0 / (max(1.0, release_ms) / 1000 * sr))
        atk = math.exp(-1.0 / (max(0.1, attack_ms) / 1000 * sr))
        fast, _ = lfilter([1 - atk], [1, -atk], level,
                          zi=np.array([state * atk]))
        env, _ = lfilter([1 - rel], [1, -rel], level,
                         zi=np.array([state * rel]))
        env = np.maximum(fast, env)
        return env, float(env[-1]) if len(env) else state

    # ---------------------------------------------------------- nodes
    def _deesser(self, x, p, sr):
        amount = min(max(float(p.get("amount", 30.0)), 0.0), 100.0) / 100.0
        if amount <= 0:
            return x
        band = self._deess_bp.process(x, "highpass", 5500.0, 0.0, 0.707, sr)
        env, self._deess_env = self._envelope(
            np.abs(band), 1.0, 50.0, sr, self._deess_env)
        over = np.maximum(0.0, env - 0.01)
        gain = np.maximum(1.0 - amount * 0.6,
                          1.0 / (1.0 + amount * over * 8.0))
        return x * gain

    def _eq(self, x, p, sr):
        y = self._eq_hp.process(
            x, "highpass", float(p.get("low_cut_hz", 80.0)), 0.0, 0.707, sr)
        pres = float(p.get("presence_db", 0.0))
        if abs(pres) > 0.01:
            y = self._eq_peak.process(y, "peaking", 3200.0, pres, 0.9, sr)
        shelf = float(p.get("high_shelf_db", 0.0))
        if abs(shelf) > 0.01:
            y = self._eq_shelf.process(y, "highshelf", 6500.0, shelf, 0.707, sr)
        return y

    def _compressor(self, x, p, sr):
        thr = float(p.get("threshold_db", -18.0))
        ratio = max(1.0, float(p.get("ratio", 2.5)))
        makeup = 10 ** (float(p.get("makeup_db", 0.0)) / 20)
        knee = 6.0
        env, self._comp_env = self._envelope(
            np.abs(x), float(p.get("attack_ms", 10.0)),
            float(p.get("release_ms", 120.0)), sr, self._comp_env)
        over = 20 * np.log10(env + 1e-9) - thr
        slope = 1.0 / ratio - 1.0
        gr_db = np.where(
            over <= -knee / 2, 0.0,
            np.where(over >= knee / 2, over * slope,
                     slope * (over + knee / 2) ** 2 / (2 * knee)))
        return x * (10 ** (gr_db / 20)) * makeup

    def _reverb(self, x, p, sr):
        wet = min(max(float(p.get("wet_pct", 6.0)), 0.0), 35.0) / 100.0
        if wet <= 0:
            return x
        decay = min(max(float(p.get("decay_s", 0.22)), 0.05), 2.0)
        if self._verb_combs is None or self._verb_combs[0][2] != sr:
            delays = [int(d * sr / 44100) for d in (1116, 1188, 1277, 1356)]
            self._verb_combs = [
                [np.zeros(d), 0, sr, 0.0] for d in delays]
            self._verb_allpass = [
                [np.zeros(int(d * sr / 44100)), 0] for d in (556, 441)]
        predelay = int(float(p.get("predelay_ms", 4.0)) / 1000 * sr)
        src = np.concatenate([self._verb_predelay, x])
        if predelay > 0:
            delayed = src[:len(x)]
            self._verb_predelay = src[len(x):len(x) + predelay]
        else:
            delayed = x
            self._verb_predelay = np.zeros(0)
        fb = 10 ** (-3.0 * (1116 / 44100) / decay)
        fb = min(fb, 0.92)
        wet_sig = np.zeros_like(x)
        for comb in self._verb_combs:
            buf, pos = comb[0], comb[1]
            out = np.empty_like(x)
            lp = comb[3]
            done = 0
            while done < len(x):
                n = min(len(buf) - pos, len(x) - done)
                v = buf[pos:pos + n].copy()
                # damping one-pole across the chunk
                from scipy.signal import lfilter
                lp_seq, zi = lfilter([0.3], [1, -0.7], v,
                                     zi=np.array([lp * 0.7]))
                lp = float(lp_seq[-1])
                buf[pos:pos + n] = delayed[done:done + n] + lp_seq * fb
                out[done:done + n] = v
                pos = (pos + n) % len(buf)
                done += n
            comb[1], comb[3] = pos, lp
            wet_sig += out
        wet_sig /= len(self._verb_combs)
        for ap in self._verb_allpass:
            buf, pos = ap
            out = np.empty_like(x)
            done = 0
            while done < len(x):
                n = min(len(buf) - pos, len(x) - done)
                v = buf[pos:pos + n].copy()
                seg = wet_sig[done:done + n]
                out[done:done + n] = -0.5 * seg + v
                buf[pos:pos + n] = seg + 0.5 * v
                pos = (pos + n) % len(buf)
                done += n
            ap[1] = pos
            wet_sig = out
        wet_sig = self._verb_lp.process(
            wet_sig, "lowpass", float(p.get("high_cut_hz", 6000.0)),
            0.0, 0.707, sr)
        return x * (1.0 - wet) + wet_sig * wet * 1.6

    def _limiter(self, x, p, sr):
        ceiling = 10 ** (float(p.get("ceiling_db", -0.5)) / 20)
        # Soft knee tanh above 70% of ceiling.
        knee = ceiling * 0.7
        y = x.copy()
        over = np.abs(x) > knee
        if np.any(over):
            sign = np.sign(x[over])
            excess = (np.abs(x[over]) - knee) / (ceiling - knee)
            y[over] = sign * (knee + (ceiling - knee) * np.tanh(excess))
        return np.clip(y, -ceiling, ceiling)

    # ---------------------------------------------------------- chain
    def process(self, samples, config, sr):
        fx = (config or {}).get("fx") or {}
        active = [name for name in ORDER
                  if isinstance(fx.get(name), dict)
                  and fx[name].get("enabled")]
        if not active:
            return samples
        x = np.asarray(samples, dtype=np.float64)
        for name in active:
            x = getattr(self, "_" + name)(x, fx[name], int(sr))
        return x.astype(np.float32)
