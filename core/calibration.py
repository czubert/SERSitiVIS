"""
Calibration curve (signal vs concentration) and limit of detection / quantification.

LOD / LOQ:
- from the regression (ICH Q2): LOD = 3.3 * s / slope, LOQ = 10 * s / slope, s = residual standard deviation
- from blank samples (IUPAC): LOD = 3 * s_blank / slope, LOQ = 10 * s_blank / slope
With log10(concentration) on the X axis the limit is the concentration at which the fitted line reaches
mean blank signal + 3 (or 10) * s_blank, so it needs blank spectra.
"""
import re
from dataclasses import dataclass

import numpy as np
import pandas as pd

from core.analysis import peak_window
from core.processing import SNIP_HALF_WINDOW, baseline

MOLAR = {'M': 1, 'mM': 1e-3, 'uM': 1e-6, 'µM': 1e-6, 'nM': 1e-9, 'pM': 1e-12}
MASS = {'ppm': 1, 'ppb': 1e-3, 'ppt': 1e-6}
UNITS = list(MOLAR) + list(MASS)

_UNIT = r'(M|mM|uM|µM|nM|pM|ppm|ppb|ppt)(?![A-Za-z])'
_NUMBER = r'(\d+(?:[.,]\d+)?)'
_PATTERNS = [
    # 5x10-4M, 5×10^-4 M, 2.5*10-6M
    (re.compile(rf'(?<![\d.]){_NUMBER}\s*[x×*]\s*10\^?\s*([-−]\d+)\s*{_UNIT}'), 'mantissa'),
    # 10-3M, 10^-6 M
    (re.compile(rf'(?<![\d.x×*]){"10"}\^?\s*([-−]\d+)\s*{_UNIT}'), 'power'),
    # 1ppm, 0.5 mM, 1e-6M
    (re.compile(rf'(?<![\d.]){_NUMBER}(?:[eE]([-−]?\d+))?\s*{_UNIT}'), 'plain'),
]


def parse_concentration(name):
    """
    Reads the concentration from a file / spectrum name, e.g. 'S09_P_5x10-4M_6sek' -> (5e-4, 'M')
    :return: (value, unit) or None
    """
    for pattern, kind in _PATTERNS:
        match = pattern.search(name)
        if not match:
            continue
        if kind == 'mantissa':
            number, exponent, unit = match.groups()
            value = float(number.replace(',', '.')) * 10 ** int(exponent.replace('−', '-'))
        elif kind == 'power':
            exponent, unit = match.groups()
            value = 10.0 ** int(exponent.replace('−', '-'))
        else:
            number, exponent, unit = match.groups()
            value = float(number.replace(',', '.')) * (10 ** int(exponent.replace('−', '-')) if exponent else 1)
        value = float(f'{value:.10g}')  # 10x10-6 -> 1e-05, not 9.999999999e-06
        return value, ('µM' if unit == 'uM' else unit)
    return None


def convert(value, unit, target):
    """Converts within one family (molar or ppm-like). :return: value in target unit or None"""
    for family in (MOLAR, MASS):
        if unit in family and target in family:
            return value * family[unit] / family[target]
    return None


def family_of(unit):
    return next((family for family in (MOLAR, MASS) if unit in family), None)


def convenient_unit(values, unit):
    """
    Unit of the same family in which typical (median, non-zero) values are between 0.1 and 1000,
    e.g. 5e-6 M -> 'µM'
    """
    family = family_of(unit)
    values = np.asarray([v for v in values if v and np.isfinite(v)], dtype=float)
    if family is None or not len(values):
        return unit
    typical = np.median(values) * family[unit]
    candidates = [u for u in family if u != 'uM']
    return min(candidates, key=lambda u: abs(np.log10(typical / family[u]) - 1.5))


def concentrations_from_names(names):
    """
    :param names: spectra names
    :return: (Series of concentrations - NaN when not found, unit or None). The unit is chosen so that
             the numbers are convenient to read (e.g. µM instead of 0.000005 M).
    """
    parsed = {name: parse_concentration(name) for name in names}
    units = [p[1] for p in parsed.values() if p]
    if not units:
        return pd.Series(np.nan, index=list(names)), None
    unit = max(set(units), key=units.count)
    values = {name: (convert(*p, unit) if p else None) for name, p in parsed.items()}
    best = convenient_unit(values.values(), unit)
    values = {name: (None if v is None else float(f'{convert(v, unit, best):.10g}')) for name, v in values.items()}
    return pd.Series(values, dtype=float), best


def strongest_peak_range(df, half_width=20):
    """
    Raman Shift range around the strongest peak of the mean spectrum (after a rough baseline removal,
    ignoring 5 % at both ends, where edge artefacts are common)
    :return: (low, high) as ints
    """
    mean = df.mean(axis=1).dropna()
    corrected = mean - baseline(mean, 3, x=mean.index)
    margin = int(len(corrected) * 0.05)
    inner = corrected.iloc[margin:len(corrected) - margin] if margin else corrected
    center = float(inner.idxmax())
    low = max(int(df.index.min()), int(round(center - half_width)))
    high = min(int(df.index.max()) + 1, int(round(center + half_width)))
    return low, high


def peak_signal(df, low, high, method='height', mode='snip', half_window=SNIP_HALF_WINDOW):
    """
    Peak signal of every spectrum
    :param df: DataFrame, one column per spectrum
    :param method: 'height' (maximum) or 'area' (integral) above the baseline
    :param mode: baseline under the peak - 'snip', 'line' or 'none' (see analysis.peak_window)
    :return: Series
    """
    window, base = peak_window(df, low, high, mode, half_window)
    if len(window) < 3:
        raise ValueError('Peak range is too narrow')
    window = window - base
    if method == 'area':
        x = window.index.to_numpy(dtype=float)
        return pd.Series({col: np.trapezoid(window[col].to_numpy(), x) for col in window.columns})
    return window.max()


# Linearity test (Mandel, ISO 8466-1) at 99 %
LINEARITY_ALPHA = 0.01
# SERS noise grows with the signal (constant RSD), so points are weighted by 1 / signal; below 10 % of the highest
# signal the noise is taken as constant, otherwise blanks (signal ~0) would get huge weights
LINEARITY_NOISE_FLOOR = 0.1


@dataclass
class LinearityTest:
    p: float  # probability that the curvature is only noise
    linear: bool  # a straight line is enough (p >= LINEARITY_ALPHA)
    flattens: bool  # the curve bends down at high concentrations (e.g. saturated substrate)


def mandel_test(x, y, alpha=LINEARITY_ALPHA):
    """
    Mandel test (ISO 8466-1): does a parabola fit significantly better than a straight line?
    F = ((n-2)·s_line² - (n-3)·s_parabola²) / s_parabola², F distribution with 1 and n-3 degrees of freedom.
    Example: 5 levels 1-20 µM x 3 spectra with RSD 10 %, signal at 20 µM only half of the straight-line value
    (saturated substrate): LOD from the line is 2.1x too high, R² is still ~0.95, this test finds it in ~9 of 10 cases.
    On straight-line data it alarms in ~1-2 % of cases.
    :return: LinearityTest, or None with fewer than 3 levels or 4 points
    """
    from scipy.stats import f as f_distribution

    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=float)
    n = len(x)
    if n < 4 or len(np.unique(x)) < 3:
        return None
    weights = np.ones(n)
    for _ in range(3):  # weights from the fitted straight line
        line = np.polyfit(x, y, 1, w=weights)
        fitted = np.abs(np.polyval(line, x))
        if fitted.max() == 0:
            break
        weights = 1 / np.maximum(fitted, LINEARITY_NOISE_FLOOR * fitted.max())
    parabola = np.polyfit(x, y, 2, w=weights)
    s_line = np.sum(((y - np.polyval(line, x)) * weights) ** 2) / (n - 2)
    s_parabola = np.sum(((y - np.polyval(parabola, x)) * weights) ** 2) / (n - 3)
    if s_parabola <= 0:
        p = 0.0 if s_line > 0 else 1.0
    else:
        f = max(((n - 2) * s_line - (n - 3) * s_parabola) / s_parabola, 0.0)
        p = float(f_distribution.sf(f, 1, n - 3))
    return LinearityTest(p=p, linear=p >= alpha, flattens=bool(parabola[0] < 0))


@dataclass
class CalibrationResult:
    slope: float
    intercept: float
    r2: float
    n: int
    residual_sd: float
    sigma: float  # standard deviation used for LOD/LOQ
    sigma_source: str  # 'regression' or 'blank'
    log_x: bool
    lod: float  # in concentration units, NaN if it cannot be calculated
    loq: float
    linearity: LinearityTest = None  # None when there are too few levels for the test

    def predict(self, concentration):
        x = np.log10(concentration) if self.log_x else np.asarray(concentration, dtype=float)
        return self.slope * x + self.intercept


def fit_calibration(concentration, signal, log_x=False, use_blank=False):
    """
    Linear fit of signal vs concentration (or log10 concentration)
    :param concentration: array-like, one value per spectrum (0 = blank)
    :param signal: array-like, peak signal per spectrum
    :param log_x: Bool, fit against log10(concentration)
    :param use_blank: Bool, LOD/LOQ from the standard deviation of blank (concentration 0) spectra
    :return: CalibrationResult
    """
    c = np.asarray(concentration, dtype=float)
    y = np.asarray(signal, dtype=float)
    valid = ~np.isnan(c) & ~np.isnan(y)
    c, y = c[valid], y[valid]

    blank = y[c == 0]
    points = c > 0 if log_x else np.ones_like(c, dtype=bool)
    x = np.log10(c[points]) if log_x else c[points]
    y_fit = y[points]

    if len(np.unique(x)) < 2:
        raise ValueError('At least two different concentrations are needed')

    slope, intercept = np.polyfit(x, y_fit, 1)
    predicted = slope * x + intercept
    ss_res = float(np.sum((y_fit - predicted) ** 2))
    ss_tot = float(np.sum((y_fit - y_fit.mean()) ** 2))
    r2 = 1 - ss_res / ss_tot if ss_tot > 0 else np.nan
    residual_sd = np.sqrt(ss_res / (len(x) - 2)) if len(x) > 2 else np.nan

    if use_blank:
        if len(blank) < 2:
            raise ValueError('At least two blank (concentration 0) spectra are needed')
        sigma, source = float(np.std(blank, ddof=1)), 'blank'
    else:
        sigma, source = residual_sd, 'regression'

    if log_x:
        if source == 'blank':
            lod = 10 ** ((blank.mean() + 3 * sigma - intercept) / slope)
            loq = 10 ** ((blank.mean() + 10 * sigma - intercept) / slope)
        else:
            lod = loq = np.nan
    else:
        k = 3 if source == 'blank' else 3.3
        lod, loq = k * sigma / slope, 10 * sigma / slope

    if slope <= 0:  # signal does not grow with concentration - no meaningful detection limit
        lod = loq = np.nan

    return CalibrationResult(slope=float(slope), intercept=float(intercept), r2=r2, n=int(len(x)),
                             residual_sd=residual_sd, sigma=sigma, sigma_source=source, log_x=log_x,
                             lod=float(lod), loq=float(loq), linearity=mandel_test(x, y_fit))


def summary_by_concentration(concentration, signal):
    """Mean, SD, RSD and number of spectra for every concentration"""
    data = pd.DataFrame({'c': np.asarray(concentration, dtype=float), 'y': np.asarray(signal, dtype=float)})
    table = data.dropna().groupby('c')['y'].agg(['mean', 'std', 'count'])
    table['rsd'] = 100 * table['std'] / table['mean']
    return table
